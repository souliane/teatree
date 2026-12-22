import json
import logging
import os
import socket
import socketserver
import stat
import struct
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar, override

from teatree.utils.staged_socket import bind_staged

logger = logging.getLogger(__name__)


class PeerSocketError(OSError):
    pass


def peer_uid(connection: socket.socket) -> int:
    option = getattr(socket, "SO_PEERCRED", None)
    if not isinstance(option, int):
        message = "a peer-checked socket requires Linux peer credentials"
        raise PeerSocketError(message)
    data = connection.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("iII"))
    return int(struct.unpack("iII", data)[1])


def require_private_parent(path: Path, *, owner_uid: int, service: str) -> None:
    """The socket's folder is *owner_uid*'s and no one else may write into it."""
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != owner_uid or parent.st_mode & 0o022:
        message = f"{service} requires a private writable parent owned by its service"
        raise PeerSocketError(message)


def connect_checked(path: Path, *, owner_uid: int, service: str, timeout: float) -> socket.socket:
    """A connection to *service* at *path*, made only once the folder, the socket and its peer are *owner_uid*'s."""
    require_private_parent(path, owner_uid=owner_uid, service=service)
    found = path.lstat()
    if not stat.S_ISSOCK(found.st_mode) or found.st_uid != owner_uid:
        message = f"{service} socket is not its service's"
        raise PeerSocketError(message)
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(timeout)
        connection.connect(str(path))
        if peer_uid(connection) != owner_uid:
            message = f"{service} socket is served by another account"
            raise PeerSocketError(message)
    except OSError:
        connection.close()
        raise
    return connection


class JsonHandler(BaseHTTPRequestHandler):
    @override
    def log_message(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    def do_GET(self) -> None:
        self.reply(HTTPStatus.NOT_FOUND, {"status": "not-found"})

    def do_POST(self) -> None:
        self.reply(HTTPStatus.NOT_FOUND, {"status": "not-found"})

    def reply(self, status: HTTPStatus, payload: dict[str, str]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class PeerCheckedUnixServer(socketserver.UnixStreamServer):
    service: ClassVar[str]

    def __init__(self, path: Path, handler: type[BaseHTTPRequestHandler], *, caller_uid: int) -> None:
        if not path.is_absolute() or caller_uid < 0:
            message = f"{self.service} requires an absolute socket path and caller uid"
            raise PeerSocketError(message)
        self.caller_uid = caller_uid
        self.owner_uid = os.geteuid()
        self.path = path
        path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        require_private_parent(path, owner_uid=self.owner_uid, service=self.service)
        if (path.is_symlink() or path.exists()) and not stat.S_ISSOCK(path.lstat().st_mode):
            message = f"{self.service} socket path is occupied"
            raise PeerSocketError(message)
        super().__init__(str(path), handler, bind_and_activate=False)
        self.socket.close()
        self.socket = bind_staged(path, backlog=self.request_queue_size, mode=0o660, before_reveal=self._hand_to_caller)

    def _hand_to_caller(self, staged: Path) -> None:
        os.chown(staged, self.caller_uid, -1)

    def verify_request(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> bool:
        del client_address
        if not isinstance(request, socket.socket):
            return False
        request.settimeout(15)
        try:
            return peer_uid(request) in {self.caller_uid, self.owner_uid}
        except OSError:
            return False

    def server_close(self) -> None:
        super().server_close()
        self.path.unlink(missing_ok=True)

    @override
    def handle_error(self, request: socket.socket | tuple[bytes, socket.socket], client_address: object) -> None:
        del request, client_address
        logger.error("%s request failed", self.service)
