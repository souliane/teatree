"""A local GitLab that answers the reads the writer-rules probe makes, and records every request."""

import json
import socket
import threading
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from tests._ruled_repos_kit import CI_FILES, CLIENT, PRODUCT, TRANSLATIONS

STUB_IDS = {PRODUCT: 1001, CLIENT: 1002, TRANSLATIONS: 1003}
MISSING = object()
BOT_ID = 71
BOT_ACCOUNT = "factory-bot"
DEVELOPER = 30


class _ClosingServer(ThreadingHTTPServer):
    """Closes the kept-alive connections it holds when it closes, then joins their request threads."""

    daemon_threads = False

    def __init__(self, address: tuple[str, int], handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(address, handler)
        self.open_requests: set[socket.socket] = set()

    def server_close(self) -> None:
        for request in list(self.open_requests):
            with suppress(OSError):
                request.shutdown(socket.SHUT_RDWR)
        super().server_close()


@dataclass
class StubProject:
    id: int
    default_branch: str = "master"
    ci_config_path: object = None
    files: dict[str, str] = field(default_factory=dict)
    answers: bool = True


def ruled_projects() -> dict[str, StubProject]:
    return {path: StubProject(id=number, files=dict(CI_FILES[path])) for path, number in STUB_IDS.items()}


class GitLabStub:
    def __init__(self, projects: dict[str, StubProject]) -> None:
        self.projects = projects
        self.requests: list[tuple[str, str]] = []

    @property
    def methods(self) -> set[str]:
        return {method for method, _path in self.requests}

    def answer(self, route: str) -> tuple[int, object]:
        parts = [unquote(part) for part in route.split("/")]
        if parts == ["user"]:
            return 200, {"id": BOT_ID, "username": BOT_ACCOUNT}
        if parts == ["personal_access_tokens", "self"]:
            return 200, {"scopes": ["api"], "user_id": 9}
        project = self.projects.get(parts[1]) if parts[0] == "projects" and len(parts) > 1 else None
        if project is None or not project.answers:
            return 404, {"message": "404 Not Found"}
        return self._project(parts, project)

    @staticmethod
    def _project(parts: list[str], project: StubProject) -> tuple[int, object]:
        if len(parts) == 2:
            body = {"id": project.id, "path_with_namespace": parts[1], "default_branch": project.default_branch}
            return 200, body if project.ci_config_path is MISSING else {
                **body,
                "ci_config_path": project.ci_config_path,
            }
        if parts[2] == "members":
            return 200, {"access_level": DEVELOPER}
        text = project.files.get(parts[4]) if parts[2:4] == ["repository", "files"] and parts[-1] == "raw" else None
        return (200, text) if text is not None else (404, {"message": "404 Not Found"})

    @contextmanager
    def serving(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server: _ClosingServer

            def setup(self) -> None:
                super().setup()
                self.server.open_requests.add(self.connection)

            def finish(self) -> None:
                self.server.open_requests.discard(self.connection)
                super().finish()

            def do_GET(self) -> None:
                split = urlsplit(self.path)
                stub.requests.append(("GET", split.path))
                self._reply(*stub.answer(split.path.removeprefix("/api/v4/")))

            def do_POST(self) -> None:
                stub.requests.append(("POST", self.path))
                self._reply(405, {"message": "405 Method Not Allowed"})

            def _reply(self, status: int, body: object) -> None:
                payload = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_: object) -> None:
                return

        server = _ClosingServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api/v4"
        finally:
            server.shutdown()
            server.server_close()
