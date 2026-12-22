import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.http_read_proof import CURL_READ_FLAGS, CURL_READ_VALUE_OPTIONS
from teatree.session_guard.session_actions import Ownership, gated_action

URL = "https://example.invalid/read"
OWNERSHIP = Ownership(branches={"own"}, current_branch=lambda _cwd: "own", exported=frozenset())
HTTP_GATED = {
    "curl_abbreviation": f"curl --data-bin x {URL}",
    "curl_expanded": f"curl --expand-data x {URL}",
    "curl_config_short": f"curl -K file {URL}",
    "curl_config_long": f"curl --config file {URL}",
    "curl_config_stdin": f"curl -K - {URL} <<< 'data=x'",
    "curl_home": f"CURL_HOME=/tmp/config curl {URL}",
    "curl_socket": f"curl --unix-socket socket {URL}",
    "curl_header_file": f"curl -H @headers {URL}",
    "curl_override_header": f"curl -H 'X-HTTP-Method-Override: PUT' {URL}",
    "curl_scheme": "curl gophers://example.invalid/_POST",
    "curl_url_scheme": "curl --url gophers://example.invalid/_POST",
    "curl_protocol": f"curl --proto-default gopher {URL}",
    "curl_unknown": f"curl --future-write x {URL}",
    "curl_runtime_options": f"curl $OPTIONS {URL}",
    "curl_runtime_header": f"curl -H 'Accept: $OPTIONS' {URL}",
    "curl_brace_output": f"curl -o {{out,-d,x}} {URL}",
    "curl_brace_writeout": f"curl -w {{code,-d,x}} {URL}",
    "curl_glob_output": f"curl -o * {URL}",
    "curl_exported_home": f"export CURL_HOME=/tmp/config; curl {URL}",
    "curl_missing_value": f"curl {URL} --output",
    "curl_long_equals": f"curl --output=file {URL}",
    "curl_attached_method": f"curl -sXDELETE {URL}",
    "wget_execute_short": f"wget -e post_data=x {URL}",
    "wget_execute_long": f"wget --execute=method=PUT {URL}",
    "wget_execute_attached": f"wget -emethod=PUT {URL}",
    "wget_config": f"wget --config=file {URL}",
    "wget_rc": f"WGETRC=/tmp/config wget {URL}",
    "wget_exported_rc": f"export WGETRC=/tmp/config; wget {URL}",
    "wget_abbreviation": f"wget --body-d=x {URL}",
}
HTTP_READ = {
    "curl_census": f"curl -sS -o file -w '%{{http_code}}' -m 10 -H 'Accept: x' {URL}",
    "curl_cluster": f"curl -fsSL {URL}",
    "curl_head": f"curl -I {URL}",
    "curl_authorization": f"curl -sSf -H 'Authorization: x' {URL}",
    "curl_get": f"curl -X GET {URL}",
    "curl_long_values": f"curl --request HEAD --header 'Accept: x' --url {URL}",
    "wget_census": f"wget -q -O- {URL}",
    "wget_long_values": f"wget --method=GET --header='Accept: x' --timeout=5 {URL}",
    "wget_no_verbose": f"wget -nv {URL}",
    "http_positional_after_separator": f"curl -- {URL}",
    "curl_attached_timeout": f"curl -sm5 {URL}",
    "curl_empty_arguments": "curl",
    "http_version": "curl --version",
}
CURL_READ_LONG = frozenset(
    [
        "silent",
        "show-error",
        "fail",
        "fail-with-body",
        "location",
        "verbose",
        "include",
        "head",
        "ipv4",
        "ipv6",
        "compressed",
        "version",
        "output",
        "write-out",
        "max-time",
        "connect-timeout",
        "retry",
        "header",
        "dump-header",
        "user-agent",
        "url",
        "request",
    ]
)


@pytest.mark.parametrize("command", HTTP_GATED.values(), ids=HTTP_GATED)
def test_http_unproven_read_is_gated(command: str) -> None:
    action = gated_action("Bash", {"command": command}, OWNERSHIP)
    assert action is not None
    assert action.kind is ActionKind.PUBLIC_POST


@pytest.mark.parametrize("command", HTTP_READ.values(), ids=HTTP_READ)
def test_http_proven_read_stays_ungated(command: str) -> None:
    assert gated_action("Bash", {"command": command}, OWNERSHIP) is None


def test_every_unlisted_curl_option_and_abbreviation_is_gated() -> None:
    help_text = subprocess.run(["curl", "--help", "all"], capture_output=True, text=True, check=True).stdout
    options = set(re.findall(r"--([a-z][a-z0-9-]*)", help_text))
    assert len(options) > 200
    candidates = {option[:size] for option in options for size in range(3, len(option) + 1)} - CURL_READ_LONG
    escaped = [
        option
        for option in sorted(candidates)
        if gated_action("Bash", {"command": f"curl --{option} x {URL}"}, OWNERSHIP) is None
    ]
    assert not escaped


@pytest.mark.parametrize(
    "option", ["--body-data", "--body-file", "--post-data", "--post-file", "--method", "--execute", "--config"]
)
def test_wget_write_option_prefixes_are_gated(option: str) -> None:
    for size in range(3, len(option) + 1):
        assert gated_action("Bash", {"command": f"wget {option[:size]}=PUT {URL}"}, OWNERSHIP) is not None


@pytest.fixture
def http_recorder() -> Iterator[tuple[str, list[tuple[str, int]]]]:
    requests: list[tuple[str, int]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append((self.command, int(self.headers.get("Content-Length", "0"))))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_POST(self) -> None:
            self.do_GET()

        def log_message(self, _format: str, *args: object) -> None:
            pass

    class DualStackServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self) -> None:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    with DualStackServer(("::", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://localhost:{server.server_port}/read", requests
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize("option", sorted(CURL_READ_FLAGS | CURL_READ_VALUE_OPTIONS))
def test_each_curl_read_option_on_the_wire(
    option: str, http_recorder: tuple[str, list[tuple[str, int]]], tmp_path: Path
) -> None:
    url, requests = http_recorder
    if option in {"-6", "--ipv6"}:
        # IPv6 only makes `localhost` ::1, which a runner may lack; the mapped form needs no ::1 to reach the socket.
        url = url.replace("//localhost:", "//[::ffff:127.0.0.1]:")
    values = {
        **dict.fromkeys({"-o", "--output", "-D", "--dump-header"}, str(tmp_path / "output")),
        **dict.fromkeys({"-w", "--write-out"}, "%{http_code}"),
        **dict.fromkeys({"-m", "--max-time", "--connect-timeout"}, "5"),
        **dict.fromkeys({"-H", "--header"}, "Accept: application/json"),
        **dict.fromkeys({"-A", "--user-agent"}, "read-proof"),
        **dict.fromkeys({"-X", "--request"}, "GET"),
        "--retry": "0",
        "--url": url,
    }
    arguments = [option, values[option]] if option in values else [option]
    if option != "--url":
        arguments.append(url)
    result = subprocess.run(
        ["curl", "--max-time", "5", *arguments],
        env={"HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if option == "--version":
        assert result.stdout.startswith("curl ")
        assert requests == []
    else:
        assert requests == [("HEAD" if option in {"-I", "--head"} else "GET", 0)]
