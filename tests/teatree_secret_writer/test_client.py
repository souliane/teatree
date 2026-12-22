import os
import socketserver
import tempfile
import threading
from collections.abc import Iterator
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar, override
from unittest.mock import patch

import pytest

from teatree.secret_writer.client import SecretWriterClient, SecretWriterError


class CannedReply(BaseHTTPRequestHandler):
    reply: ClassVar[tuple[int, bytes]] = (HTTPStatus.OK, b"")

    @override
    def log_message(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        status, body = self.reply
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def canned() -> Iterator[tuple[SecretWriterClient, type[CannedReply]]]:
    with tempfile.TemporaryDirectory(prefix="secret-writer-client-", dir="/tmp") as directory:
        path = Path(directory) / "writer.sock"
        handler = type("Canned", (CannedReply,), {})
        with (
            socketserver.UnixStreamServer(str(path), handler) as server,
            patch("teatree.utils.peer_checked_socket.peer_uid", return_value=os.getuid()),
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield SecretWriterClient(path, writer_uid=os.getuid()), handler
            finally:
                server.shutdown()
                thread.join(timeout=3)


@pytest.mark.parametrize(
    ("reply", "status", "message"),
    [
        ((HTTPStatus.OK, b'{"secret": "s"}'), HTTPStatus.BAD_GATEWAY, "invalid reply"),
        ((HTTPStatus.OK, b"x" * 20_000), HTTPStatus.BAD_GATEWAY, "oversized reply"),
        ((HTTPStatus.BAD_REQUEST, b'{"error": "a named refusal"}'), HTTPStatus.BAD_REQUEST, "a named refusal"),
        ((HTTPStatus.FORBIDDEN, b"<html>"), HTTPStatus.FORBIDDEN, "refused with HTTP 403"),
    ],
)
def test_a_reply_other_than_a_put_result_is_an_error_carrying_its_status(
    canned: tuple[SecretWriterClient, type[CannedReply]], reply: tuple[int, bytes], status: int, message: str
) -> None:
    client, handler = canned
    handler.reply = reply

    with pytest.raises(SecretWriterError, match=message) as refused:
        client.put("claude", "jane", "max", "synthetic-value")

    assert refused.value.status == status
    assert "synthetic-value" not in str(refused.value)


def test_a_missing_socket_is_an_unavailable_writer(tmp_path: Path) -> None:
    client = SecretWriterClient(tmp_path / "absent.sock")

    with pytest.raises(SecretWriterError) as refused:
        client.put("claude", "jane", "max", "synthetic-value")

    assert refused.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert not client.healthy()
