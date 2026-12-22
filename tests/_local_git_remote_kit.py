"""A bare repository on 127.0.0.1 that real git clones and pushes over HTTP, and that records every password it is shown.

A password in ``readers`` may fetch, one in ``writers`` may also push; any other is answered 401, as the forge does.
"""

import base64
import os
import subprocess
import threading
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self

_PUSH_SERVICE = "git-receive-pack"


def _backend_answer(output: bytes) -> tuple[int, list[tuple[str, str]], bytes]:
    head, _, content = output.partition(b"\r\n\r\n")
    status = 200
    headers: list[tuple[str, str]] = []
    for line in head.decode().splitlines():
        name, _, value = line.partition(": ")
        if name.lower() == "status":
            status = int(value.split()[0])
        else:
            headers.append((name, value))
    return status, headers, content


class _RemoteServer(ThreadingHTTPServer):
    def __init__(self, remote: "LocalRemote") -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.remote = remote


class _Handler(BaseHTTPRequestHandler):
    server: _RemoteServer

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def log_message(self, *_: object) -> None:
        return

    def _service(self) -> str:
        query = self.path.partition("?")[2]
        named = next((part.removeprefix("service=") for part in query.split("&") if part.startswith("service=")), "")
        return named or self.path.partition("?")[0].rstrip("/").rsplit("/", 1)[-1]

    def _password(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return None
        return base64.b64decode(header.removeprefix("Basic ")).decode().partition(":")[2]

    def _serve(self) -> None:
        remote = self.server.remote
        service, password = self._service(), self._password()
        if password is not None:
            remote.shown.append((service, password))
        allowed = remote.writers if service == _PUSH_SERVICE else remote.readers
        if password in allowed:
            self._relay()
        else:
            self._refuse()

    def _refuse(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="git"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _relay(self) -> None:
        path, _, query = self.path.partition("?")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        environment = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(self.server.remote.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "REQUEST_METHOD": self.command,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
            "REMOTE_USER": "oauth2",
            "REMOTE_ADDR": "127.0.0.1",
        }
        done = subprocess.run(["git", "http-backend"], input=body, env=environment, capture_output=True, check=False)
        status, headers, content = _backend_answer(done.stdout)
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class LocalRemote:
    def __init__(self, root: Path, project: str, *, readers: Iterable[str], writers: Iterable[str]) -> None:
        self.root = root
        self.project = project
        self.writers = frozenset(writers)
        self.readers = frozenset(readers) | self.writers
        self.shown: list[tuple[str, str]] = []
        self.bare = root / f"{project}.git"
        self._server = _RemoteServer(self)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    @property
    def url(self) -> str:
        return f"{self.origin}/{self.project}.git"

    def passwords_shown(self, service: str) -> list[str]:
        return [password for shown, password in self.shown if shown == service]

    def __enter__(self) -> Self:
        self.bare.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(self.bare)], check=True)
        subprocess.run(["git", "-C", str(self.bare), "config", "http.receivepack", "true"], check=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
