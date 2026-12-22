"""Stop a socket a test thread blocks in accept() on, on Linux too, and join that thread."""

import socket
import threading
from contextlib import suppress


def close_listener(listener: socket.socket, accepting: threading.Thread) -> None:
    with suppress(OSError):
        listener.shutdown(socket.SHUT_RDWR)  # on Linux a bare close leaves accept() blocked
    listener.close()
    accepting.join(5)
