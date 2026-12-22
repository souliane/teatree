"""Socket Mode clients whose close is recorded, and whose threads are all stopped when the block ends."""

from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from slack_sdk.socket_mode import SocketModeClient

_REAL_INIT = SocketModeClient.__init__
_REAL_CLOSE = SocketModeClient.close


@contextmanager
def recorded_close() -> Generator[MagicMock]:
    made: list[SocketModeClient] = []

    def init(client: SocketModeClient, *args: object, **kwargs: object) -> None:
        _REAL_INIT(client, *args, **kwargs)
        made.append(client)

    try:
        with (
            patch.object(SocketModeClient, "__init__", autospec=True, side_effect=init),
            patch.object(SocketModeClient, "close", autospec=True, side_effect=_REAL_CLOSE) as closed,
        ):
            yield closed
    finally:
        for client in made:
            _REAL_CLOSE(client)
            client.current_session_runner.shutdown()  # the SDK's close leaves this runner looping
